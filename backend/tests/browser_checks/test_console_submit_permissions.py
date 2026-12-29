"""无任务页权限时提交测评停留在控制台，并展示可复制的已受理任务 ID。"""

from urllib.parse import urlsplit

from playwright.sync_api import expect

MODEL = "AutoEval-Demo"
MANIFEST = "gpqa-lite"
REGULAR_PERMISSIONS = ["page.console", "action.evaluation.submit"]


def regular_user() -> dict:
    return {
        "id": "regular-user",
        "provider": "local",
        "login": "regular",
        "display_name": "普通用户",
        "role": "regular",
        "permissions": REGULAR_PERMISSIONS,
    }


def test_accuracy_submit_without_task_permission_stays_on_console(browser_page):
    page, url, _ = browser_page
    target = {
        "id": "target",
        "remote_model": MODEL,
        "service_name": MODEL,
        "service_kind": "local",
        "base_url": "https://model.example.invalid/v1",
    }
    node = {
        "id": "node",
        "binding_key": "演示执行节点",
        "host": "runner.example.invalid",
        "port": 22,
        "username": "demo",
    }
    config = {
        "id": "gpqa-config",
        "display_name": "GPQA · 示例配置",
        "target_id": "target",
        "dataset": "GPQA",
        "sha256": "b" * 64,
        "input_ready": True,
        "config": {"subcommand": "llm_accuracy", "params": {}},
        "runtime_config": {"manifest_ids": [MANIFEST], "resource_ids": ["node"]},
    }
    submissions = []

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/autoeval/v1")
        if path == "/auth/me":
            data = regular_user()
        elif request.method == "GET":
            data = {
                "/target-bindings": [target],
                "/ssh-resources": [node],
                "/planning/options": {
                    "compilations": [config],
                    "curves": [],
                    "manifests": [
                        {"id": MANIFEST, "scope": "lite", "dataset": "GPQA", "sample_count": 4}
                    ],
                },
                "/planning/active-probe": None,
            }.get(path, [])
        elif path == "/planning/resources/preview":
            data = []
        elif path == "/planning/batch-configure":
            data = [
                {
                    "dataset": "GPQA",
                    "compilation_id": config["id"],
                    "display_name": config["display_name"],
                    "input_id": "standard-input",
                    "manifest_ids": [MANIFEST],
                    "blocking_reasons": [],
                }
            ]
        elif path == "/planning/resources/preflight":
            data = {
                "id": "check",
                "state": "completed",
                "result": {"execution_ready": True, "blocking_reasons": []},
            }
        elif path == "/planning/probes":
            route.fulfill(status=503, json={"detail": "探测执行器未启用"})
            return
        elif path == "/evaluation-tasks":
            submissions.append(
                (request.post_data_json, request.headers.get("idempotency-key"))
            )
            data = {"run_id": "accuracy-run"}
        else:
            raise AssertionError(f"Unexpected write: {request.method} {path}")
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#console")
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text(MODEL, exact=True).click()
    page.get_by_label("启用 GPQA", exact=True).check()
    page.get_by_label("GPQA 样本范围", exact=True).select_option(MANIFEST)
    page.get_by_role("button", name="环境检查", exact=True).click()
    submit = page.get_by_role("button", name="提交测评", exact=True)
    expect(submit).to_be_enabled()
    submit.click()
    expect(page).to_have_url(url + "/#console")
    expect(page.get_by_role("status").filter(has_text="已受理测评任务")).to_contain_text(
        "accuracy-run"
    )
    expect(page.get_by_role("button", name="复制任务 ID")).to_be_visible()
    submit.click()
    keys = [key for _, key in submissions]
    assert len(keys) == 2 and keys[0] == keys[1]


def test_performance_submit_without_task_permission_stays_on_console(browser_page):
    page, url, _ = browser_page
    target = {
        "id": "model",
        "remote_model": MODEL,
        "base_url": "https://model.example.invalid/v1",
    }
    node = {
        "id": "node",
        "binding_key": "演示执行节点",
        "host": "runner.example.invalid",
        "port": 22,
        "username": "demo",
    }
    submissions = []

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix("/api/autoeval/v1")
        if path == "/auth/me":
            data = regular_user()
        elif request.method == "GET":
            data = {
                "/ssh-resources": [node],
                "/target-bindings": [target],
                "/planning/probes/check": {
                    "id": "check",
                    "state": "completed",
                    "result": {"execution_ready": True},
                },
            }.get(path, [])
        elif path == "/planning/resources/preflight":
            data = {
                "id": "check",
                "state": "completed",
                "result": {"execution_ready": True},
            }
        elif path == "/evaluation-tasks":
            submissions.append(
                (request.post_data_json, request.headers.get("idempotency-key"))
            )
            data = {"run_id": "performance-run"}
        else:
            raise AssertionError(f"Unexpected write: {request.method} {path}")
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#console/performance")
    page.get_by_label("模型服务", exact=True).select_option("model")
    page.get_by_label("SSH 执行节点").select_option("node")
    page.get_by_role("button", name="环境预检").click()
    submit = page.get_by_role("button", name="提交性能测评")
    expect(submit).to_be_enabled()
    submit.click()
    expect(page).to_have_url(url + "/#console/performance")
    expect(page.get_by_role("status").filter(has_text="已受理性能测评任务")).to_contain_text(
        "performance-run"
    )
    expect(page.get_by_role("button", name="复制任务 ID")).to_be_visible()
    submit.click()
    keys = [key for _, key in submissions]
    assert len(keys) == 2 and keys[0] == keys[1]