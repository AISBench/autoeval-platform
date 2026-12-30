"""Browser contracts for list filters keeping the selected value in the request."""


def test_task_dataset_filter_survives_state_change(browser_page):
    requests = []

    def api(route):
        url = route.request.url.split("/api/autoeval/v1", 1)[-1]
        path, _, query = url.partition("?")
        params = dict(
            part.split("=", 1) for part in query.split("&") if "=" in part
        )
        payload = {"data": []}
        if path == "/auth/me":
            payload = {
                "data": {
                    "id": "fixture-user",
                    "provider": "local",
                    "login": "fixture",
                    "display_name": "演示用户",
                    "role": "regular",
                }
            }
        elif path == "/evaluation-tasks":
            requests.append(params)
            completed = params.get("state") == "completed"
            datasets = ["MMMU-Pro"] if completed else ["GPQA", "MMMU-Pro"]
            rows = [] if completed else [{
                "id": "task-a",
                "state": "completed",
                "created_at": "2026-12-01T00:00:00Z",
                "model": "demo-model",
                "datasets": ["GPQA"],
                "sample_count": 2,
                "resource_kind": "docker_local",
                "created_by_name": "alice",
            }]
            payload = {
                "data": rows,
                "next_offset": None,
                "statistics": {
                    "total": len(rows), "active": 0, "completed": len(rows), "failed_cancelled": 0
                },
                "filters": {"creators": ["alice"], "datasets": datasets},
                "request_id": "fixture",
            }
        route.fulfill(status=200, json=payload)

    page, origin, _ = browser_page
    page.route("**/api/autoeval/v1/**", api)
    page.goto(origin + "/#tasks")
    page.get_by_label("任务数据集筛选").select_option("GPQA")
    page.get_by_text("task-a", exact=False).first.wait_for()
    page.get_by_label("任务创建人筛选").select_option("user:alice")
    page.get_by_label("任务状态筛选").select_option("completed")
    page.wait_for_timeout(6000)
    # 状态切换后后端不再返回 GPQA，但下拉仍需保留已选值并继续按它请求。
    assert page.get_by_label("任务数据集筛选").input_value() == "GPQA"
    assert page.get_by_label("任务创建人筛选").input_value() == "user:alice"
    assert page.get_by_label("任务数据集筛选").locator("option[value='GPQA']").count() == 1
    assert page.get_by_label("任务创建人筛选").locator("option[value='user:alice']").count() == 1
    assert requests[-1].get("dataset") == "GPQA" and requests[-1].get("creator") == "alice"
    page.get_by_label("任务数据集筛选").select_option("")
    page.get_by_label("任务创建人筛选").select_option("all")
    page.wait_for_timeout(6000)
    assert not requests[-1].get("dataset") and not requests[-1].get("creator")


def test_report_dataset_filter_survives_task_type_change(browser_page):
    requests = []

    def api(route):
        url = route.request.url.split("/api/autoeval/v1", 1)[-1]
        path, _, query = url.partition("?")
        params = dict(
            part.split("=", 1) for part in query.split("&") if "=" in part
        )
        payload = {"data": []}
        if path == "/auth/me":
            payload = {
                "data": {
                    "id": "fixture-user",
                    "provider": "local",
                    "login": "fixture",
                    "display_name": "演示用户",
                    "role": "regular",
                }
            }
        elif path == "/reports":
            requests.append(params)
            performance = params.get("task_type") == "performance"
            payload = {
                "data": [],
                "next_offset": None,
                "total": 0,
                "filters": {
                    "models": ["GPQA-Model"],
                    "analysis_statuses": [],
                    "creators": ["alice"],
                    "datasets": [] if performance else ["GPQA"],
                },
                "request_id": "fixture",
            }
        route.fulfill(status=200, json=payload)

    page, origin, _ = browser_page
    page.route("**/api/autoeval/v1/**", api)
    page.goto(origin + "/#reports")
    page.get_by_label("报告数据集筛选").select_option("GPQA")
    page.get_by_label("报告创建人筛选").select_option("user:alice")
    page.get_by_label("报告任务类型筛选").select_option("performance")
    page.wait_for_timeout(3000)
    # 任务类型切换后后端不再返回 GPQA，但下拉仍需保留已选值并继续按它请求。
    assert page.get_by_label("报告数据集筛选").input_value() == "GPQA"
    assert page.get_by_label("报告创建人筛选").input_value() == "user:alice"
    assert page.get_by_label("报告数据集筛选").get_by_role("option", name="GPQA").count() == 1
    assert requests[-1].get("dataset") == "GPQA" and requests[-1].get("creator") == "alice"
    page.get_by_label("报告数据集筛选").select_option("")
    page.get_by_label("报告创建人筛选").select_option("all")
    page.wait_for_timeout(3000)
    assert not requests[-1].get("dataset") and not requests[-1].get("creator")